### Fixed — a bot that has to wait is no script error on a Mac (#1707)

On a Mac, `keepalive.sh` could record critical `script_error` events while nothing was wrong: at each look while a bot's request for its own compaction had to wait, for example until its turn was over, or while text stood in the input box that nobody had submitted. macOS's bash 3.2 runs the script's error trap inside `$( )` even when the answer "no" is expected. These places no longer record it. What keepalive decides, types and logs stays the same, and nothing changes on Linux.
