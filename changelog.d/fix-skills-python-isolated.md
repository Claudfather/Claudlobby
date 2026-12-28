### Fixed — the skills start Python in its isolated mode

In five skills (`deploy-status`, `finance`, `fleet-digest`, `gws-reauth` and `spending`) a command hands Python its program on the command line, as a module or on standard input. These commands now start Python with `-I`, as the runtime scripts do, so that a start depends on nothing but the script. The test that holds the runtime scripts to it reads the skills too.
