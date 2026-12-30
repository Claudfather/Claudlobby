### Fixed — the example pre-briefing script uses a reserved example host and refuses to run until it is edited

`claudlobby/_runtime_scripts/personal/finance-presync.sh` takes the address of both requests from `API_BASE`, which ships as `https://api.example.com`. Until you set it to your data source, the script says so and stops. It loads `~/.env` before it sets the address, so the address it checks is the one it uses.
