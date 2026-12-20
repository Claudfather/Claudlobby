### Removed — the Spotify connector (#3495, #3398 fork F15)

`library/mcp/spotify.json` and its guide `library/integrations/spotify.md` are gone. The fragment ran `@modelcontextprotocol/server-spotify`, a package npm has never had, so the server never started for anyone. The tools the guide listed came from a different server, which needs a browser sign-in and could not run unattended either.

**What to do:** nothing is needed for a working fleet. A fleet that still lists `spotify` under `mcp:` or `integrations:` now gets `mcp-missing` and `integration-missing` warnings from `config validate`, and its bots compose and start without it; remove the entries to clear the warnings, and delete `SPOTIFY_CLIENT_ID` and `SPOTIFY_CLIENT_SECRET` from the fleet `.env`. A fleet that wants a Spotify server can bring its own fragment as `local/<fleet>/library/mcp/spotify.json`. Every shipped `npx` server now carries an exact version, with no exception.
