### Changed — Bot startup

The CLI and bot startup now read the four `.env` levels in Python. Startup skips
unsupported lines and keeps later settings. `claudlobby config validate` lists
the affected files and line numbers without showing their contents. The fleet
pulse reports skipped lines once per incident and retries failed deliveries.
