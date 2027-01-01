### Fixed — a screen that was read right no longer leaves an error on record (#1707)

Under systemd, `keepalive.sh` and `fleet-pulse.sh` could record a `script_error` although nothing had failed. They look for a sign in a bot's screen and stop at the first match. When some of the text was still to be written then, the writer failed, and the script's error trap recorded that. The answer was right every time. Now such a writer may stop early. The same holds for the pulse's list of changed files, which ends at its limit.
