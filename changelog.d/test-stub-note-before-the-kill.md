### Fixed — a heavy-slot test no longer fails on a note its stand-in browser had not finished

`test_a_render_whose_proxy_ends_early_is_stopped` could read an empty or missing
`stub.json`: the stand-in killed the proxy first and wrote the file after, while the
runner was already stopping it. It now has the whole note in place before the kill.
