### Added — busy worker canary checks (#3070, #611)

`canary up --worker-activity turn` and `--worker-activity tool` exercise the two busy signals that suppress a false stuck-pane alert while a static manager still triggers it.
