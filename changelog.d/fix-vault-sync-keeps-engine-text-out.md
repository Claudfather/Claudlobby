### Fixed — the scheduled vault sync keeps the engine's own text out of its log, event and alert

vault-sync: a failed sync's log line, its `vault_sync` event and its alert now carry the exit code, never the engine's own refusal text, which can name files; running the same sync by hand, `claudron sync --vault <path>`, shows that text. A sync that ends in a warning no longer appends the engine's detail to its log line.
